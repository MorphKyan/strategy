from datetime import date

import pandas as pd
import pytest

from src.platform_core.etf_premium import EtfPremiumStore


SAT = "CN_ETF:513100.SH"


@pytest.fixture
def premium_data(tmp_path):
    dates = pd.bdate_range("2024-06-03", periods=10).date
    close = [1.0] * 5 + [1.10] * 5
    (tmp_path / "etf_nav").mkdir()
    pd.DataFrame({"trade_date": dates, "unit_nav": 1.0, "cum_nav": 1.0}).to_csv(
        tmp_path / "etf_nav" / "513100.csv", index=False
    )
    pd.DataFrame({"trade_date": dates, "close": close}).to_csv(tmp_path / "513100.csv", index=False)
    return tmp_path, list(dates)


def test_premium_pairs_same_day_price_and_nav(premium_data):
    data_dir, dates = premium_data
    history = EtfPremiumStore(data_dir).observable_history(SAT, dates[-1])
    assert history.loc[dates[5], "premium"] == pytest.approx(0.10)


def test_publication_lag_blocks_lookahead(premium_data):
    data_dir, dates = premium_data
    store = EtfPremiumStore(data_dir)

    for asof in (dates[5], dates[6]):
        history = store.observable_history(SAT, asof)
        assert history["premium"].iloc[-1] == pytest.approx(0.0)

    history = store.observable_history(SAT, dates[7])
    assert history.index[-1] == dates[5]
    assert history["premium"].iloc[-1] == pytest.approx(0.10)


def test_lag_counts_trading_days_not_calendar_days(premium_data):
    data_dir, dates = premium_data
    history = EtfPremiumStore(data_dir).observable_history(SAT, dates[6])
    assert history.index[-1] == dates[4]


def test_returns_empty_when_history_shorter_than_lag(premium_data):
    data_dir, dates = premium_data
    assert EtfPremiumStore(data_dir).observable_history(SAT, dates[1], publication_lag_days=5).empty


@pytest.mark.parametrize("lag", [-1, 0, 1])
def test_publication_lag_cannot_be_disabled(premium_data, lag):
    data_dir, dates = premium_data
    with pytest.raises(ValueError, match="发布滞后"):
        EtfPremiumStore(data_dir).observable_history(SAT, dates[-1], publication_lag_days=lag)


@pytest.mark.parametrize("nav", [0, -1, float("nan"), float("inf")])
def test_invalid_nav_fails_before_building_premium(premium_data, nav):
    data_dir, dates = premium_data
    pd.DataFrame({"trade_date": dates, "unit_nav": nav}).to_csv(data_dir / "etf_nav/513100.csv", index=False)
    with pytest.raises(ValueError, match="有限正数"):
        EtfPremiumStore(data_dir).observable_history(SAT, dates[-1])


def test_missing_nav_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        EtfPremiumStore(tmp_path).observable_history(SAT, date(2024, 6, 3))
