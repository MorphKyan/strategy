"""Synthetic cash subscription, two later sales, record-date dividend and immutable advice."""
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from src.platform_core.live import LivePortfolio
from src.platform_core.live_manual_trade import Trade, preview, record_confirmed
from src.platform_core.live_trade_edit import editable
from src.platform_core.live_publication import AccountConflict, image


class DistributionReplay(unittest.TestCase):
    def test_reprices_dividend_without_treating_flow_as_income(self):
        with tempfile.TemporaryDirectory() as sandbox:
            root=Path(sandbox)
            days=['2024-01-'+str(i) for i in (22,23,24,25,26)]
            header='code,trade_date,open_price,high_price,low_price,close_price,volume,amount,adjust_factor'
            (root/'AAA.csv').write_text(header+'\n'+'\n'.join(f'AAA,{d},10,10,10,10,1000,10000,1' for d in days))
            (root/'platform_dividends.csv').write_text('code,record_date,ex_date,payment_date,dividend_per_share\nAAA,2024-01-23,2024-01-24,2024-01-25,0.10\n')
            cfg={'platform':{'run_name':'test'},'data':{'data_dir':str(root)},'assets':[{'asset_id':'A','code':'AAA','name':'A','lot_size':1}],'execution':{'fee':{'rate':0,'min_fee':0}},'strategy':{'strategy_name':'monthly_equal_weight','params':{'universe':['A']}}}
            p=LivePortfolio('fixture',cfg,output_root=root/'accounts')
            hold=root/'empty.csv';hold.write_text('code,quantity\n')
            p.reconcile(hold,cash=1000,asof_date=days[0])
            ledger=p.portfolio_dir/'execution_ledger.csv'
            ledger.write_text('date,event,code,quantity,price,gross_amount,fee,cash_delta,external_flow\n'+days[0]+',INITIAL_CAPITAL,,0,0,0,0,1000,1000\n')
            def apply(t,n):
                s=preview(p,t)
                return record_confirmed(p,format(n,'032x'),t,s['revision'],s['result_revision'])
            first=Trade(days[1],'BUY','AAA','20','10','1')
            apply(first,1)
            apply(Trade(days[2],'SELL','AAA','2','10','1'),2)
            apply(Trade(days[3],'SELL','AAA','3','10','0'),3)
            # Actual deposit is explicitly journaled and reconciled on the last day.
            with ledger.open('a') as f:
                f.write(days[4]+',DEPOSIT,,0,0,0,0,100,100\n')
            holding=root/'held.csv'; holding.write_text('code,quantity,cost_basis\nAAA,15,10.05\n')
            p.reconcile(holding,cash=950,asof_date=days[4],external_flow=100)
            trades=editable(ledger.read_bytes())
            original=image(p.portfolio_dir)
            with self.assertRaisesRegex(AccountConflict,'2024-01-25'):
                preview(p,replace(first,quantity='3',edit_id=trades[0]['edit_id']))
            self.assertEqual(original,image(p.portfolio_dir))
            p.tickets_dir.mkdir(exist_ok=True)
            ticket=p.tickets_dir/f'ticket_{days[4]}.txt';ticket.write_bytes(b'issued')
            edit=replace(first,quantity='30',edit_id=trades[0]['edit_id'])
            summary=preview(p,edit)
            self.assertEqual(summary,preview(p,edit))
            self.assertTrue(apply(edit,4))
            self.assertFalse(record_confirmed(p,format(4,'032x'),edit,summary['revision'],summary['result_revision']))
            state=p._load_state()
            self.assertEqual(state.cash,851)
            self.assertEqual(state.positions['A'].quantity,25)
            self.assertEqual(next(iter(state.live_accounting['dividends'].values()))['amount'],3)
            self.assertEqual(p._read_real_nav_rows()[-1]['external_flow'],'100.00')
            self.assertEqual(p._read_real_nav_rows()[-1]['total_value'],'1101.00')
            self.assertEqual(ticket.read_bytes(),b'issued')
            self.assertEqual(len(state.live_accounting['trade_revisions']),1)
