"""Full redemption and re-entry: never synthesize weight, risk time, or P&L from zero capital."""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src.platform_core import live_email
from src.platform_core.live import LivePortfolio


@pytest.fixture
def segmented(tmp_path):
    market = tmp_path / "market"
    market.mkdir()
    days = pd.bdate_range("2024-02-19", periods=6)
    pd.DataFrame(dict(trade_date=days, close=[10, 11, 10, 5, 5, 4.75])).to_csv(market / "AAA.csv", index=False)
    cfg = {"data": {"data_dir": str(market)}, "assets": [{"asset_id": "A", "code": "AAA", "name": "A"}],
           "strategy": {"strategy_name": "monthly_equal_weight", "params": {"universe": ["A"]}}}
    folder = tmp_path / "account"
    folder.mkdir()
    labels = days.strftime("%Y-%m-%d")
    rows = [dict(date=d, cash=c, positions_value=t-c, total_value=t, external_flow=f) for d,c,t,f in
            zip(labels, [0,0,0,500,0,0], [1000,0,0,500,500,475], [1000,-1100,0,500,0,0])]
    LivePortfolio._recompute_unit_chain(rows)
    pd.DataFrame(rows).to_csv(folder / "real_nav.csv", index=False)
    fields = ["date","event","code","quantity","price","gross_amount","fee","cash_delta","external_flow"]
    pd.DataFrame([
        (labels[0],"INITIAL_CAPITAL","",0,0,0,0,1000,1000),
        (labels[0],"BUY","AAA",100,10,1000,0,-1000,0),
        (labels[1],"SELL","AAA",100,11,1100,0,1100,0),
        (labels[1],"WITHDRAWAL","",0,0,0,0,-1100,-1100),
        (labels[3],"DEPOSIT","",0,0,0,0,500,500),
        (labels[4],"BUY","AAA",100,5,500,0,-500,0),
    ], columns=fields).to_csv(folder / "execution_ledger.csv", index=False)
    (folder / "portfolio_state.json").write_text(json.dumps({"live_accounting": {}}))
    return cfg,folder,labels


def test_redeem_then_reenter_links_both_invested_segments(segmented, monkeypatch):
    cfg, folder, d = segmented
    nav, _, weights, linked, chain = live_email.load_daily_history(cfg,folder,d[-1])
    assert list(nav.units.iloc[1:3]) == [0,0]
    assert weights.loc[d[1]:d[2]].isna().all().all()
    assert np.isfinite(chain).all() and list(chain) == pytest.approx([1,1.1,1.1,1.1,1.1,1.045])
    assert list(linked.AAA) == pytest.approx([0,.1,0,0,0,-.055])
    assert (nav.total_value.diff()-nav.external_flow).sum() == 75
    monkeypatch.setattr(live_email,"_chart",lambda *a:b"fixture")
    body, images, _ = live_email.build_daily_email(cfg,folder,d[-1],"fixture")
    assert len(images) == 6 and "3期收益观测" in body
    body, _, _ = live_email.build_daily_email(cfg,folder,d[2],"fixture")
    assert "零份额" in body and "nan%" not in body


@pytest.mark.parametrize("kind", ["concealed_flow","nonzero_units","negative_value","unreported_reentry"])
def test_invalid_zero_or_reentry_not_masked(segmented, kind):
    cfg, folder, d = segmented
    path = folder / "real_nav.csv"
    nav = pd.read_csv(path)
    if kind == "concealed_flow":
        nav.loc[1,"external_flow"] = 0
    elif kind == "nonzero_units":
        nav.loc[2,"units"] = 1
    elif kind == "negative_value":
        nav["total_value"] = nav.total_value.astype(float)
        nav.loc[2,"total_value"] = -.01
    else:
        nav.loc[3,"external_flow"] = 499.99
    nav.to_csv(path,index=False)
    with pytest.raises(ValueError):
        live_email.load_daily_history(cfg,folder,d[-1])


@pytest.mark.parametrize("raw,total,passes", [(1000.001,1000.,True),(1000.01,1000.,False),
                                                (1000.006,1000.,False)])
def test_rounding_at_single_endpoint_is_half_cent_not_one_cent(segmented, raw, total, passes):
    cfg, folder, d = segmented
    # Existing single position is 100 shares; cash is zero. Vary the unrounded economic value only.
    path = Path(cfg["data"]["data_dir"])/"AAA.csv"
    data = pd.read_csv(path)
    data["close"] = data.close.astype(float)
    data.loc[0,"close"] = raw / 100
    data.to_csv(path,index=False)
    if passes:
        nav, _, weights, *_ = live_email.load_daily_history(cfg,folder,d[0])
        assert nav.total_value.iloc[0] == total and weights.AAA.iloc[0] == 1
    else:
        with pytest.raises(ValueError):
            live_email.load_daily_history(cfg,folder,d[0])


def test_monthly_model_excludes_idle_exposure_without_erasing_calendar_difference(segmented):
    from datetime import date
    from src.platform_core.attribution import build_live_attribution, load_real_nav, render_attribution_md
    _, folder, d = segmented
    live = load_real_nav(folder)
    # The continuously invested shadow doubles only while the real portfolio is empty.
    shadow = [dict(date=day, cash=0, total_value=n) for day,n in zip(d,[1000,1100,2200,2200,2200,2090])]
    result = build_live_attribution(live, shadow, date(2024,2,1), date(2024,2,29))
    assert result["observations"] == 3 and result["unfunded_intervals"] == 2
    assert result["real_cum_return"] == pytest.approx(.045)
    assert result["shadow_cum_return"] == pytest.approx(.045)
    assert result["calendar_shadow_return"] == pytest.approx(1.09)
    assert result["calendar_return_difference"] == pytest.approx(-1.045)
    assert "完整日历" in render_attribution_md(result,"live","shadow","2024-02")
    with pytest.raises(ValueError,match="模型估值"):
        build_live_attribution(live,shadow[:3]+shadow[4:],date(2024,2,1),date(2024,2,29))
