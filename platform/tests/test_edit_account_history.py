"""Historical corrections: user-facing preview/confirm, no real accounts or notifications."""
from dataclasses import asdict
from decimal import Decimal

from src.platform_core import manual_inbox as inbox
from src.platform_core.live_publication import image
from test_investment import ledger, record, account as personal_account, preview, confirm
from test_strategy_entries import setup, HEADERS, URL
from test_live_manual_trade import account, BUY, SELL


def test_edit_deposit_with_later_trades(ledger):
    client, _ = ledger
    uid = record(client, amount='30')
    record(client, 'buy', symbol='AAA', qty='2', price='10', fee='0.5')
    record(client, 'sell', symbol='AAA', qty='1', price='11', fee='1')
    before = personal_account(client)
    rejected = preview(client, edit_id=uid,amount='20')
    assert rejected.status_code == 409 and '2024-01-02' in rejected.text
    assert personal_account(client) == before
    approved = preview(client, edit_id=uid,amount='40').json()
    assert approved['replay_cash']=='29.50'
    for _ in range(2):
        assert confirm(client, approved['ticket']).status_code==200
    after=personal_account(client)
    assert len(after['history'])==3 and after['history'][-1]['id']==uid
    assert after['cash']=='29.50' and after['positions']=={'AAA':'1'}


def test_edit_strategy_through_existing_writer(setup, tmp_path):
    client,p=setup
    def submit(row):
        resp=client.post(URL+'preview',headers=HEADERS,json=row)
        assert resp.status_code==200,resp.text
        uid=resp.json()['id']
        assert client.post(URL+'confirm',headers=HEADERS,json={'id':uid}).json()['status']=='pending'
        inbox.drain(p)
        assert client.post(URL+'confirm',headers=HEADERS,json={'id':uid}).json()['status']=='applied'
        return uid
    def trades():
        return client.get(URL+'trades',headers=HEADERS).json()['trades']
    submit(asdict(BUY)); submit(asdict(SELL)); submit(dict(asdict(SELL),quantity='20'))
    targets=trades()
    before=image(p.portfolio_dir)
    bad=client.post(URL+'preview',headers=HEADERS,json=dict(targets[0],quantity='25'))
    assert bad.status_code==409 and '2024-01-31' in bad.text and image(p.portfolio_dir)==before
    p.tickets_dir.mkdir(exist_ok=True)
    ticket=p.tickets_dir/'ticket_2024-01-31.txt'
    ticket.write_bytes(b'unchanged advice')
    correction=dict(targets[0],quantity='120',fee='2')
    a=client.post(URL+'preview',headers=HEADERS,json=correction).json()['summary']
    b=client.post(URL+'preview',headers=HEADERS,json=correction).json()['summary']
    assert a==b and a['replay_from']==BUY.day and a['replay_through']==SELL.day
    uid=submit(correction)
    after=image(p.portfolio_dir)
    with inbox.database() as db:
        db.execute("UPDATE requests SET status='pending' WHERE id=?",(uid,))
    inbox.drain(p)
    assert image(p.portfolio_dir)==after and ticket.read_bytes()==b'unchanged advice'
    assert len(trades())==3
    assert p._load_state().positions['A'].quantity==90
    assert Decimal(p._read_real_nav_rows()[-1]['cash'])==Decimal('9114.03')
    assert len(p._load_state().live_accounting['trade_revisions'])==1


def test_interrupted_correction_recovers_approved_generation(setup, monkeypatch):
    from src.platform_core import live_publication as txn
    import pytest
    client,p=setup
    for row in (asdict(BUY),asdict(SELL)):
        uid=client.post(URL+'preview',headers=HEADERS,json=row).json()['id']
        client.post(URL+'confirm',headers=HEADERS,json={'id':uid})
        inbox.drain(p)
    old=client.get(URL+'trades',headers=HEADERS).json()['trades'][0]
    uid=client.post(URL+'preview',headers=HEADERS,json=dict(old,fee='2')).json()['id']
    client.post(URL+'confirm',headers=HEADERS,json={'id':uid})
    replace=txn._replace
    count=0
    def interrupted(path,content):
        nonlocal count
        if count==1:
            raise OSError('synthetic interruption')
        count+=1
        return replace(path,content)
    with monkeypatch.context() as patch:
        patch.setattr(txn,'_replace',interrupted)
        with pytest.raises(OSError,match='synthetic'):
            inbox.drain(p)
    assert client.get(URL+'trades',headers=HEADERS).status_code==409
    inbox.drain(p)
    assert client.post(URL+'confirm',headers=HEADERS,json={'id':uid}).json()['status']=='applied'
    assert len(p._load_state().live_accounting['trade_revisions'])==1
    assert p._load_state().cash==9095.43


def test_existing_internal_transfer_is_editable_without_cross_ledger_side_effect(setup):
    client,p=setup
    def submit(row):
        reply=client.post(URL+'preview',headers=HEADERS,json=row)
        assert reply.status_code==200,reply.text
        uid=reply.json()['id']
        client.post(URL+'confirm',headers=HEADERS,json={'id':uid})
        inbox.drain(p)
        assert client.post(URL+'confirm',headers=HEADERS,json={'id':uid}).json()['status']=='applied'
    # Seed a legacy internal transfer with a fully reconciled cash-offset accounting image.
    submit(dict(asdict(BUY),quantity='100',price='10',fee='0'))
    ledger=p.portfolio_dir/'execution_ledger.csv'
    ledger.write_bytes(ledger.read_bytes().replace(b',BUY,',b',INTERNAL_TRANSFER_IN,'))
    submit(asdict(SELL))
    row=client.get(URL+'trades',headers=HEADERS).json()['trades'][0]
    assert row['event']=='INTERNAL_TRANSFER_IN'
    submit(dict(row,quantity='120'))
    assert p._load_state().positions['A'].quantity==110
    assert p._load_state().cash==8909.93
    assert p._read_real_nav_rows()[1]['external_flow']=='0.00'
    assert client.post(URL+'preview',headers=HEADERS,json=dict(asdict(BUY),event='INTERNAL_TRANSFER_IN')).status_code==422
