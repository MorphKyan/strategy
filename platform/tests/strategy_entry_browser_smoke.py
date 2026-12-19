"""Opt-in synthetic browser smoke. Build dashboard_web first, then run from platform/."""
import os
import socket
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from playwright.sync_api import sync_playwright
from test_platform_live import _make_portfolio, _write_holdings


def smoke(folder):
    p = _make_portfolio(folder)
    days = sorted(d.isoformat() for i in range(7) if (d := date.today()-timedelta(days=i)).weekday()<5)[-3:]
    initial, trade_day, _ = days
    for path in p.market_dir.glob('*.csv'):
        s = path.read_text()
        for old,new in zip(('2024-01-29','2024-01-30','2024-01-31'),days):
            s = s.replace(old,new)
        path.write_text(s)
    p.reconcile(_write_holdings(folder/'h.csv',[]),cash=10000,asof_date=initial)
    (p.portfolio_dir/'execution_ledger.csv').write_text(
        'date,event,code,quantity,price,gross_amount,fee,cash_delta,external_flow\n'
        f'{initial},INITIAL_CAPITAL,,0,0,0,0,10000,10000\n')
    p.cycle(trade_day,do_sync=False)
    cfg=folder/'config.yaml'
    cfg.write_text(yaml.safe_dump(dict(p.config,output={"live_dir":str(p.output_root)})))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    url=f'http://127.0.0.1:{port}'
    env={**os.environ,'LIVE_CONFIG':str(cfg),'LIVE_PORTFOLIO':p.portfolio_id,'TM_STRATEGY_INBOX':str(folder),
         'TM_STRATEGY_WRITE':'1','TM_INVESTMENT_ORIGIN':url,'TM_INVESTMENT_TOKEN':'t'*32}
    server=subprocess.Popen([sys.executable,'-m','uvicorn','src.platform_dashboard.api:app','--host','127.0.0.1','--port',str(port)],env=env)
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.getenv("TEST_CHROMIUM"))
            page=browser.new_page()
            for _ in range(60):
                if server.poll() is not None:
                    raise RuntimeError('Test dashboard exited.')
                try:
                    page.goto(url)
                    break
                except Exception:
                    time.sleep(.2)
            page.get_by_label('访问令牌',exact=True).fill('t'*32)
            page.get_by_role('button',name='打开策略账本').click()
            for label,value in [('成交日',trade_day),('证券代码','AAA'),('成交数量','100'),('成交单价','10.125'),('实际手续费','5')]:
                page.get_by_label(label,exact=True).fill(value)
            page.get_by_role('button',name='预览',exact=True).click()
            page.get_by_text('8982.50',exact=False).first.wait_for()
            page.get_by_role('button',name='确认提交').click()
            page.get_by_text('待入账',exact=False).first.wait_for()
            assert p._load_state().cash==10000
            result=subprocess.run([sys.executable,'scripts/run_live_scheduler.py','--run-once','--no-sync','--no-notify',
                                   '--asof-date',trade_day],env=env,check=True,capture_output=True,text=True)
            assert '当日建议已冻结' in result.stdout, result.stdout
            page.get_by_role('button',name='刷新状态').click()
            page.get_by_text('已入账',exact=False).first.wait_for()
            assert p._load_state().cash==8982.5
            browser.close()
            print('Chromium + FastAPI + scheduler: pending -> applied, same day frozen')
    finally:
        server.terminate()
        server.wait()


if __name__=='__main__':
    with TemporaryDirectory() as temp:
        smoke(Path(temp))
