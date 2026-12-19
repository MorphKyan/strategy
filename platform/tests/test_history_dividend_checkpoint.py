"""A fee correction must not move a confirmed dividend, even if NAV still matches."""
from dataclasses import replace
from datetime import date

import pytest

from src.platform_core.live_manual_trade import Trade, preview, record_confirmed
from src.platform_core.live_publication import AccountConflict, image
from src.platform_core.live_trade_edit import editable
from test_live_manual_trade import account


@pytest.fixture(params=['2024-01-31', '2024-02-01'], ids=['paid', 'pending'])
def confirmed_dividend(account, request):
    p=account
    pay=request.param
    feed=p.market_dir/'platform_dividends.csv'
    feed.write_text('code,record_date,ex_date,payment_date,dividend_per_share\n'
                    f'AAA,2024-01-30,2024-01-31,{pay},0.10\n')
    buy=Trade('2024-01-30','BUY','AAA','20','10','1')
    summary=preview(p,buy)
    record_confirmed(p,'1'*32,buy,summary['revision'],summary['result_revision'])
    p.mark_to_market('2024-01-31')
    row=editable(image(p.portfolio_dir)['execution_ledger.csv'])[0]
    edit=replace(buy,fee='2',edit_id=row['edit_id'])
    return p,feed,pay,edit


def test_fee_only_preserves_confirmed_dividend(confirmed_dividend):
    p,_,pay,edit=confirmed_dividend
    before=p._load_state()
    summary=preview(p,edit)
    assert record_confirmed(p,'2'*32,edit,summary['revision'],summary['result_revision'])
    after=p._load_state()
    dividends=after.live_accounting['dividends']
    assert dividends==before.live_accounting['dividends']
    event=next(iter(dividends.values()))
    assert (event['payment_date'],event['amount'],event['paid'])==(pay,2,pay=='2024-01-31')
    assert after.dividend_receivables==before.dividend_receivables
    assert after.cash==before.cash-1


def test_changed_payment_date_refuses_preview_and_confirmation(confirmed_dividend):
    p,feed,pay,edit=confirmed_dividend
    before=image(p.portfolio_dir)
    summary=preview(p,edit)
    feed.write_text(feed.read_text().replace(','+pay+',0.10',',2024-02-05,0.10'))
    message=pay+'.*2024-02-05'
    with pytest.raises(AccountConflict,match=message):
        preview(p,edit)
    with pytest.raises(AccountConflict,match=message):
        record_confirmed(p,'2'*32,edit,summary['revision'],summary['result_revision'])
    assert image(p.portfolio_dir)==before


def test_uncorroborated_checkpoint_refuses_correction(confirmed_dividend):
    p,_,pay,edit=confirmed_dividend
    from src.platform_core.live import write_json
    state=p._load_state()
    if pay=='2024-01-31':
        next(iter(state.live_accounting['dividends'].values()))['paid']=False
        reason='2024-01-31.*到账状态'
    else:
        state.dividend_receivables[0]['payment_date']=date(2024,2,7)
        reason='2024-02-07.*应收股息'
    write_json(p.state_path,state.to_dict())
    before=image(p.portfolio_dir)
    with pytest.raises(AccountConflict,match=reason):
        preview(p,edit)
    assert image(p.portfolio_dir)==before
