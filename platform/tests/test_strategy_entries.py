from dataclasses import asdict

import pytest
import yaml
from fastapi.testclient import TestClient

from src.platform_core import manual_inbox as inbox
from src.platform_core.live_publication import image
from src.platform_dashboard.api import app
from test_live_manual_trade import account, BUY

HEADERS = {"authorization": "Bearer "+"t"*32, "origin": "https://example.test"}
URL = "/api/strategy-entries/"


@pytest.fixture
def setup(account, tmp_path, monkeypatch):
    config = tmp_path/"strategy.yaml"
    config.write_text(yaml.safe_dump(dict(account.config, output={"live_dir": str(account.output_root)})))
    folder = tmp_path/"inbox"
    folder.mkdir()
    for k,v in {"LIVE_CONFIG": str(config), "LIVE_PORTFOLIO": account.portfolio_id,
                "TM_STRATEGY_INBOX": str(folder), "TM_INVESTMENT_TOKEN": "t"*32,
                "TM_INVESTMENT_ORIGIN": HEADERS["origin"], "TM_STRATEGY_WRITE":"1"}.items():
        monkeypatch.setenv(k,v)
    return TestClient(app), account


def test_sent_then_booked(setup, monkeypatch):
    client, p = setup
    mail = []
    def notify(subject, body):
        mail.append((subject,body))
        return True
    day = BUY.day
    result = p.cycle(day, do_sync=False, notifier=notify)
    assert result.notified and mail
    originals = {f: f.read_bytes() for f in p.tickets_dir.iterdir()}
    emitted = list(mail)
    before = image(p.portfolio_dir)
    resp = client.post(URL+"preview", headers=HEADERS, json=asdict(BUY))
    assert resp.status_code == 200, resp.text
    ticket = {"id": resp.json()["id"]}
    for _ in range(2):
        assert client.post(URL+"confirm", headers=HEADERS,json=ticket).json()["status"] == "pending"
    assert before == image(p.portfolio_dir)
    inbox.drain(inbox.account())
    # Simulate worker death after ledger commit and before inbox acknowledgement.
    with inbox.database() as db:
        db.execute("UPDATE requests SET status='pending'")
    inbox.drain(inbox.account())
    assert client.post(URL+"confirm",headers=HEADERS,json=ticket).json()["status"] == "applied"
    assert client.get(URL+"requests",headers=HEADERS).json()["requests"][0]["status"] == "applied"
    assert p._load_state().cash == 8982.50 and p._load_state().positions['A'].quantity == 100
    assert (p.portfolio_dir/"execution_ledger.csv").read_text().count(",BUY,")==1
    assert p.cycle(day, do_sync=False, notifier=notify).preserved_plan
    assert emitted == mail and originals == {f:f.read_bytes() for f in p.tickets_dir.iterdir()}
    with pytest.raises(ValueError,match="冻结"):
        p.plan(day)
    from src.platform_core.strategy_registry import get_strategy_class
    strategy = get_strategy_class(p.strategy_config["strategy_name"])
    generate = strategy.generate_targets
    seen = []
    def observe(self, context):
        seen.append((context.state.cash, context.state.positions["A"].quantity))
        return generate(self, context)
    monkeypatch.setattr(strategy, "generate_targets", observe)
    next_day = p.cycle("2024-01-31",do_sync=False, notifier=notify)
    assert seen == [(8982.5, 100)]
    assert next_day.notified and len(mail)>len(emitted)
    assert p._read_real_nav_rows()[-1]["positions_value"] == "1000.00"
    assert client.post(URL+"preview",headers=HEADERS,json=asdict(BUY)).status_code==409


def test_scope_pre_send_sell_stale_and_disabled(setup,monkeypatch):
    client,p=setup
    row=asdict(BUY)
    assert client.get(URL+"requests").status_code==401
    assert client.post(URL+"preview",headers={**HEADERS,"origin":"https://other.test"},json=row).status_code==403
    assert client.post(URL+"preview",headers=HEADERS,json=dict(row,event="SELL")).status_code==409
    def submit(trade):
        res = client.post(URL+"preview",headers=HEADERS,json=trade)
        assert res.status_code==200,res.text
        uid=res.json()["id"]
        assert client.post(URL+"confirm",headers=HEADERS,json={"id":uid}).json()["status"]=="pending"
        return uid
    a,b=submit(row),submit(row)
    inbox.drain(p)
    def statuses():
        return {r["id"]:r["status"] for r in client.get(URL+"requests",headers=HEADERS).json()["requests"]}
    assert statuses()=={a:"applied",b:"rejected"}
    assert not p.tickets_dir.exists()
    sell=submit(dict(row,event="SELL",quantity="15"))
    inbox.drain(p)
    assert statuses()[sell]=="applied" and p._load_state().positions["A"].quantity==85
    assert p.cycle(BUY.day,do_sync=False).plan
    monkeypatch.delenv("TM_STRATEGY_WRITE")
    assert not client.get(URL+"status").json()["enabled"]
    assert client.post(URL+"preview",headers=HEADERS,json=row).status_code==403
