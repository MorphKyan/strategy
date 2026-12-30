import json
import sys

import pytest

from src.platform_core.live_publication import image
from test_live_share_splits import setup, OPEN, EX, NEXT


def source(p, rate, record=OPEN, ex=EX, pay=NEXT):
    path = p.market_dir/"platform_dividends.csv"
    path.write_text(f"code,record_date,ex_date,payment_date,dividend_per_share\nAAA,{record},{ex},{pay},{rate}\n")
    return path


@pytest.mark.parametrize("paid", [False, True])
def test_changed_terms_diagnose_45_and_preserve_real_cash_and_frozen_nav(tmp_path, paid):
    p, h, _ = setup(tmp_path, feed=False)
    source(p, ".50")
    p.mark_to_market(EX)
    if paid:
        p.mark_to_market(NEXT)
    before = image(p.portfolio_dir)
    source(p, ".05")
    row, = p.audit_dividends(NEXT)
    assert row["booked_amount"] == "50.00" and row["expected_amount"] == "5.00"
    assert row["difference"] == "-45.00" and row["paid"] is paid and row["rate_changed"]
    assert row["status"] == "review" and float(row["checked_quantity"]) == 100
    for action in [lambda:p.plan(NEXT), lambda:p.mark_to_market(NEXT), lambda:p.reconcile(h,5,NEXT)]:
        with pytest.raises(ValueError,match="-45.00"):
            action()
        assert image(p.portfolio_dir) == before
    s = p._load_state()
    assert s.cash == (50 if paid else 0)
    if paid:
        frozen = p.mark_to_market(EX)
        assert not frozen["written"] and frozen["dividend_comparison"][0]["difference"] == "-45.00"
        assert image(p.portfolio_dir) == before
    else:
        assert [r["amount"] for r in s.dividend_receivables] == [50]


@pytest.mark.parametrize("changed",["record","ex","payment","all_overlapping","registered_shares"])
def test_changed_dates_or_record_shares_not_hidden_by_equal_cash(tmp_path, changed):
    p, _, _ = setup(tmp_path,feed=False)
    source(p,"0.00")
    p.mark_to_market(EX)
    if changed == "registered_shares":
        st=json.loads(p.state_path.read_text())
        st["live_accounting"]["holdings"][OPEN]["A"] = 90
        p.state_path.write_text(json.dumps(st))
    else:
        kwargs = dict(record=EX) if changed == "record" else dict(ex=NEXT) if changed == "ex" else (
            dict(pay="2024-02-01") if changed == "payment" else dict(record=EX,ex=NEXT,pay="2024-02-01"))
        source(p,"0.00",**kwargs)
    before = image(p.portfolio_dir)
    row, = p.audit_dividends(NEXT)
    assert row["status"] == "review" and row["difference"] == "+0.00" and row["issues"]
    with pytest.raises(ValueError,match="逐笔人工对账"):
        p.mark_to_market(NEXT)
    assert image(p.portfolio_dir) == before


def test_exact_or_proved_zero_is_not_a_false_discrepancy(tmp_path):
    p, _, ledger = setup(tmp_path, feed=False, quantity=0)
    ledger.write_text("\n".join(ledger.read_text().splitlines()[:2]) + "\n")
    source(p,".50")
    p.mark_to_market(EX)
    assert p.audit_dividends(EX)[0]["status"] == "matched"
    source(p,".05")
    row, = p.audit_dividends(NEXT)
    assert row["difference"] == "+0.00" and row["rate_changed"] and row["status"] == "matched"
    assert p.mark_to_market(NEXT)["cash"] == 0


def test_audit_cli_is_read_only_and_reports_unknown_rather_than_fabricated_zero(tmp_path,monkeypatch,capsys):
    import yaml
    from scripts import run_live_cycle as cli
    p,_,_ = setup(tmp_path,feed=False)
    path = source(p,".50")
    p.mark_to_market(EX)
    cfg = tmp_path/"cfg.yaml"
    cfg.write_text(yaml.safe_dump(p.config))
    monkeypatch.setattr(sys,"argv",["live","audit-dividends","--config",str(cfg),"--portfolio",p.portfolio_id,
                                  "--output-root",str(p.output_root),"--asof-date",NEXT])
    before = image(p.portfolio_dir)
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out)[0]["difference"] == "+0.00"
    path.unlink()
    assert cli.main() == 2
    assert json.loads(capsys.readouterr().out)[0]["difference"] is None
    assert image(p.portfolio_dir) == before


def test_manual_cash_dividend_is_not_exempt_from_restatement_check(tmp_path):
    p, _, ledger = setup(tmp_path, feed=False)
    source(p,".05")
    with ledger.open("a") as f:
        f.write(f"{EX},DIVIDEND_RECEIVABLE,AAA,100,0,50,0,0,0\n")
        f.write(f"{NEXT},DIVIDEND_PAYMENT,AAA,0,0,50,0,50,0\n")
    before=image(p.portfolio_dir)
    checks=p.audit_dividends(NEXT)
    assert len(checks)==2 and sorted(r["paid"] for r in checks)==[False, True]
    assert all(r["difference"]=="-45.00" and r["status"]=="review" for r in checks)
    with pytest.raises(ValueError,match="人工分红流水"):
        p.mark_to_market(NEXT)
    assert image(p.portfolio_dir)==before


def test_matching_source_does_not_hide_different_manual_payment(tmp_path):
    p,_,ledger=setup(tmp_path,feed=False)
    source(p,".05")
    p.mark_to_market(NEXT)
    with ledger.open("a") as f:
        f.write(f"{NEXT},DIVIDEND_PAYMENT,AAA,0,0,50,0,50,0\n")
    row,=p.audit_dividends(NEXT)
    assert row["status"]=="review" and row["difference"]=="+0.00"
    assert row["manual_comparisons"]==[{"event":"DIVIDEND_PAYMENT","date":NEXT,"amount":"50.00","difference":"-45.00"}]
    with pytest.raises(ValueError,match="-45.00"):
        p.mark_to_market(NEXT)
