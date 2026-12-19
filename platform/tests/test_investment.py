"""HTTP-level tests for the personal ledger, using no strategy or broker data."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.platform_dashboard.investment import router


BASE = "/api/investment"
TOKEN = "synthetic-investment-token-not-for-use"
ORIGIN = "http://testserver"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
POST = {**AUTH, "Origin": ORIGIN}
DAY = "2024-01-02"


@pytest.fixture
def ledger(monkeypatch, tmp_path):
    db = tmp_path / "personal.sqlite3"
    strategy = tmp_path / "strategy-state.json"
    strategy.write_bytes(b'{"synthetic":true}')
    for key, value in {
        "DB": str(db),
        "TOKEN": TOKEN,
        "WRITE": "1",
        "ORIGIN": ORIGIN,
    }.items():
        monkeypatch.setenv(f"TM_INVESTMENT_{key}", value)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        yield client, db
    assert strategy.read_bytes() == b'{"synthetic":true}'


def preview(client, kind="deposit", **fields):
    return client.post(f"{BASE}/preview", headers=POST, json={"day": DAY, "kind": kind, **fields})


def ticket(client, kind="deposit", **fields):
    response = preview(client, kind, **fields)
    assert response.status_code == 200, response.text
    return response.json()["ticket"]


def confirm(client, value):
    return client.post(f"{BASE}/confirm", headers=POST, json={"ticket": value})


def record(client, kind="deposit", **fields):
    response = confirm(client, ticket(client, kind, **fields))
    assert response.status_code == 200, response.text
    return response.json()["id"]


def account(client):
    response = client.get(f"{BASE}/account", headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def test_default_disabled_does_not_create_storage(ledger, monkeypatch):
    client, db = ledger
    for key in ("DB", "TOKEN", "WRITE", "ORIGIN"):
        monkeypatch.delenv(f"TM_INVESTMENT_{key}")
    assert client.get(f"{BASE}/status").json() == {"configured": False, "writable": False}
    assert preview(client, amount="1").status_code >= 400
    assert not db.exists()


def test_read_only_keeps_existing_ledger_unchanged(ledger, monkeypatch):
    client, db = ledger
    record(client, amount="40")
    existing = db.read_bytes()
    monkeypatch.delenv("TM_INVESTMENT_WRITE")
    assert client.get(f"{BASE}/status").json() == {"configured": True, "writable": False}
    assert Decimal(account(client)["cash"]) == Decimal("40")
    assert preview(client, amount="1").status_code >= 400
    assert db.read_bytes() == existing


@pytest.mark.parametrize("headers", [
    {"Origin": ORIGIN},
    {"Origin": ORIGIN, "Authorization": "Bearer wrong"},
    AUTH,
    {**AUTH, "Origin": "http://other.example"},
    {**AUTH, "Origin": "null"},
])
def test_mutation_requires_exact_origin_and_auth(ledger, headers):
    client, db = ledger
    response = client.post(f"{BASE}/preview", headers=headers, json={"day": DAY, "kind": "deposit", "amount": "10"})
    assert response.status_code in {401, 403}
    assert client.get(f"{BASE}/account").status_code in {401, 403}
    assert not db.exists()


def test_preview_is_non_mutating_and_confirmation_is_replay_safe(ledger):
    client, db = ledger
    value = ticket(client, amount="25.05")
    assert not db.exists()
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: confirm(client, value), range(2)))
    assert [reply.status_code for reply in replies] == [200, 200]
    assert replies[0].json()["id"] == replies[1].json()["id"]
    assert Decimal(account(client)["cash"]) == Decimal("25.05")
    assert len(account(client)["history"]) == 1


def test_account_posts_cash_fees_positions_and_external_flows(ledger):
    client, _ = ledger
    record(client, amount="25.05")
    record(client, "opening_position", symbol="563020", qty="3")
    record(client, "buy", symbol="563020", qty="2", price="1.123", fee="0.01")
    record(client, "sell", symbol="563020", qty="1", price="1.23", fee="0.02")
    record(client, "withdraw", amount="0.25")
    snapshot = account(client)
    assert Decimal(snapshot["cash"]) == Decimal("23.75")
    assert Decimal(snapshot["positions"]["563020"]) == Decimal("4")
    assert {row["kind"] for row in snapshot["history"]} == {
        "deposit", "opening_position", "buy", "sell", "withdraw",
    }
    assert {Decimal(row["cash_delta"]) for row in snapshot["history"]} == {
        Decimal("25.05"), Decimal("0"), Decimal("-2.26"), Decimal("1.21"), Decimal("-0.25"),
    }


def test_stale_preview_is_rejected_and_cannot_overdraw(ledger):
    client, _ = ledger
    record(client, amount="10")
    first = ticket(client, "withdraw", amount="7")
    stale = ticket(client, "withdraw", amount="6")
    assert confirm(client, first).status_code == 200
    assert confirm(client, stale).status_code == 409
    assert Decimal(account(client)["cash"]) == Decimal("3")
    assert len(account(client)["history"]) == 2


@pytest.mark.parametrize(("kind", "fields"), [
    ("deposit", {"amount": "NaN"}),
    ("deposit", {"amount": "1e10"}),
    ("deposit", {"amount": "-1"}),
    ("deposit", {"amount": "0.001"}),
    ("deposit", {"amount": 1}),
    ("deposit", {"amount": "1", "day": "9999-01-01"}),
    ("withdraw", {"amount": "1"}),
    ("sell", {"symbol": "563020", "qty": "1", "price": "1", "fee": "0"}),
    ("transfer", {"symbol": "563020", "qty": "1"}),
])
def test_invalid_or_unsupported_entries_never_persist(ledger, kind, fields):
    client, db = ledger
    assert preview(client, kind, **fields).status_code in {400, 409, 422}
    assert not db.exists()


def test_backdated_drafts_and_altered_confirmation_fail(ledger):
    client, _ = ledger
    record(client, amount="5")
    assert preview(client, amount="1", day="2024-01-01").status_code in {400, 409, 422}
    value = ticket(client, amount="2")
    assert confirm(client, "x" + value).status_code in {400, 403, 409, 422}
    assert Decimal(account(client)["cash"]) == Decimal("5")


def test_expired_first_preview_does_not_poison_an_empty_ledger(ledger, monkeypatch):
    from src.platform_dashboard import investment

    client, _ = ledger
    value = ticket(client, amount="2")
    now = investment.time.time()
    with monkeypatch.context() as expiry:
        from types import SimpleNamespace

        expiry.setattr(investment, "time", SimpleNamespace(time=lambda: now + 601))
        assert confirm(client, value).status_code == 409
    record(client, amount="3")
    assert Decimal(account(client)["cash"]) == Decimal("3")
