from datetime import date

import pandas as pd
import pytest

from src.platform_core.live_email import load_daily_history
from src.platform_core.live_publication import image
from test_live_share_splits import setup, OPEN, EX, NEXT
from test_live_dividend_restatements import source


def closed(p, *, missing=False):
    source(p, "1", pay=EX)
    path = p.market_dir/"AAA.csv"
    bars = pd.read_csv(path)
    if missing:
        bars = bars[bars.trade_date != EX]
    else:
        bars.loc[bars.trade_date==EX, ["volume","amount"]] = 0
        bars.loc[bars.trade_date==EX, ["open_price","high_price","low_price","close_price"]] = 10
    bars.loc[bars.trade_date==NEXT, ["open_price","high_price","low_price","close_price"]] = 9
    bars.to_csv(path, index=False)


@pytest.mark.parametrize("missing", [False,True])
def test_held_old_unit_cannot_receive_dividend_on_top_of_cum_price(tmp_path,missing):
    p,h,_ = setup(tmp_path,feed=False)
    closed(p,missing=missing)
    data = p._load_data(date.fromisoformat(EX))
    assert data.bars_on(date.fromisoformat(EX))["A"].valuation_only_reason=="unverified_ex_price"
    before=image(p.portfolio_dir)
    for f in (lambda:p.mark_to_market(EX),lambda:p.plan(EX),lambda:p.reconcile(h,100,EX)):
        with pytest.raises(ValueError,match="除权价格"):
            f()
        assert image(p.portfolio_dir)==before
    # 9*100 + confirmed payment 100, never the false 10*100+100.
    resumed = p.mark_to_market(NEXT)
    assert resumed["total_value"] == 1000
    assert "A" not in resumed["asset_changes"]  # yesterday's carried price was unverified
    before=image(p.portfolio_dir)
    with pytest.raises(ValueError,match="停牌除息"):
        p.backfill_missing_valuations(NEXT)
    assert image(p.portfolio_dir)==before


@pytest.mark.parametrize("missing", [False, True])
def test_nonheld_security_or_existing_verified_raw_snapshot_not_revalued(tmp_path, missing):
    p,_,_ = setup(tmp_path,feed=False)
    # Book a genuine ex-price of 9 with trading before a later source revision.
    source(p,"1",pay=EX)
    path=p.market_dir/"AAA.csv"
    bars=pd.read_csv(path)
    bars.loc[bars.trade_date==EX, ["open_price","high_price","low_price","close_price"]] = 9
    bars.to_csv(path,index=False)
    assert p.mark_to_market(EX)["total_value"]==1000
    closed(p,missing=missing)
    before=image(p.portfolio_dir)
    v = p.mark_to_market(EX)
    assert not v["written"] and v["total_value"]==1000 and image(p.portfolio_dir)==before
    nav, adjusted, *_=load_daily_history(p.config,p.portfolio_dir,EX)
    assert nav.total_value.iloc[-1]==1000 and pd.isna(adjusted.AAA.iloc[-1])
    # An account with no shares in AAA can still value its cash (no false full quote).
    from src.platform_core.live import LivePortfolio
    q=LivePortfolio("cash-only",p.config,output_root=p.output_root)
    h=tmp_path/"empty.csv";h.write_text("code,quantity\n")
    q.reconcile(h,1000,OPEN)
    assert q.mark_to_market(EX)["total_value"]==1000
    assert q._read_real_nav_rows()[-1]["valuation_prices_status"]=="unavailable"
