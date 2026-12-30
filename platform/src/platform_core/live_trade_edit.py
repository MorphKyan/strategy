"""Chronological accounting replay, isolated from all strategy decisions and notifications."""
import csv
import io
import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from .live import LivePortfolio
from .live_email import load_daily_history
from .live_publication import AccountConflict, digest, image, revision
from .live_dividends import apply_dividends
from .models import PortfolioState
from .valuation_prices import decode_valuation_prices
from .live_ex_prices import require_ex_prices
from .live_splits import closing_quantities, convert_position, history_splits


def ledger(data):
    reader = csv.DictReader(io.StringIO(data.decode('utf-8-sig')))
    rows = list(reader)
    required={'date','event','code','quantity','price','gross_amount','fee','cash_delta','external_flow'}
    if not required.issubset(reader.fieldnames or ()) or len(reader.fieldnames) != len(set(reader.fieldnames)) or any(None in r or None in r.values() for r in rows):
        raise AccountConflict('流水缺列或列名重复')
    return reader.fieldnames, rows


def key(i, row):
    return f"{i}:{digest(json.dumps(row, sort_keys=True).encode())}"


def editable(data):
    # Old CSV exports often store whole shares as "12700.000000". Show their
    # exact value without harmless extra zeroes; never round a genuine fraction.
    def shown(value):
        try:
            return format(D(value).normalize(), 'f')
        except ArithmeticError:
            return value
    return [dict(edit_id=key(i, r), day=r['date'], event=r['event'], code=r['code'],
                 quantity=shown(r['quantity']), price=shown(r['price']), fee=shown(r['fee']))
            for i,r in enumerate(ledger(data)[1]) if r['event'] in ('BUY','SELL','INTERNAL_TRANSFER_IN')]


def reject(day, reason):
    raise AccountConflict(f'{day}：{reason}；未修改账本')


def snapshot_dividend_feed(stage, first_affected):
    override=(stage.config.get('live') or {}).get('dividends_path') or (stage.config.get('data') or {}).get('dividends_csv')
    path=Path(override) if override else stage.market_dir/'platform_dividends.csv'
    if override and not path.exists():
        reject(first_affected,'缺少配置的分红行情文件')
    snapshot=stage.portfolio_dir/'source-dividends.csv'
    if path.exists():
        snapshot.write_bytes(path.read_bytes())
    return snapshot


def dividend_sources(stage, path, rows, original, verify, splits):
    feed=[]
    if path.exists():
        with path.open(encoding='utf-8-sig',newline='') as handle:
            feed=list(csv.DictReader(handle))
    by_key=defaultdict(list)
    for r in feed:
        by_key[(r['code'],r['record_date'],r['ex_date'])].append(r)
    asset_codes={a.asset_id:a.code for a in stage.assets.values()}
    for event in original.live_accounting.get('dividends',{}).values():
        code=asset_codes[event['asset_id']]
        matches=by_key[(code,event['record_date'],event['ex_date'])]
        if len(matches)!=1:
            reject(event['ex_date'],f'{code} 已确认分红缺少唯一的原始登记日及每份股息数据')
        payment=matches[0]['payment_date']
        if payment!=event['payment_date']:
            reject(event['ex_date'],f"{code} 已确认付款日 {event['payment_date']} 与行情 {payment} 不符，请核对分红来源")
    manual_ids=set()
    amounts={}
    for i,row in enumerate(rows):
        if row['event'] not in ('DIVIDEND_RECEIVABLE','DIVIDEND_PAYMENT'):
            continue
        field='ex_date' if row['event']=='DIVIDEND_RECEIVABLE' else 'payment_date'
        matches=[(j,f) for j,f in enumerate(feed) if f['code']==row['code'] and f[field]==row['date']]
        if len(matches)!=1:
            reject(row['date'],f"{row['code']} 股息流水缺少唯一可核对的分红行情")
        j,f=matches[0]
        manual_ids.add(j)
        q=closing_quantities(rows,splits,through=f['record_date']).get(row['code'],D(0))
        amount=D(str(round(float(q)*float(f['dividend_per_share']),2)))
        if verify and amount!=D(row['gross_amount']):
            reject(row['date'],f"{row['code']} 分红金额与登记日持仓不一致")
        amounts[i]=(amount, f, q)
    if not manual_ids:
        return path,amounts
    filtered=stage.portfolio_dir/'automatic-dividends.csv'
    with filtered.open('w',encoding='utf-8',newline='') as handle:
        w=csv.DictWriter(handle,fieldnames=list(feed[0])); w.writeheader()
        w.writerows(r for i,r in enumerate(feed) if i not in manual_ids)
    return filtered,amounts


def replay(stage, nav, rows, original, feed_path, *, verify):
    # Genuine zero opening, backed by the first dated capital record and
    # independently reconciled with every pre-edit NAV and the terminal account.
    start, end = nav[0]['date'], nav[-1]['date']
    if not rows or min(r['date'] for r in rows) != start or not any(r['event']=='INITIAL_CAPITAL' and r['date']==start for r in rows):
        reject(start, '缺少可核对的期初资金记录')
    state = PortfolioState(cash=0, live_accounting={'cash_asof':start})
    by_day = defaultdict(list)
    market = stage._load_data(date.fromisoformat(end))
    splits = history_splits(stage.config,market,stage.code_to_asset_id,original.live_accounting,start,end)
    split_days = defaultdict(list)
    for event in splits:
        split_days[event.effective_date].append(event)
    state.live_accounting['splits'] = original.live_accounting.get('splits', {}).copy()
    div_path, manual=dividend_sources(stage,feed_path,rows,original,verify,splits)
    manual_events={}
    for i,row in enumerate(rows):
        if i in manual:
            amount,source,quantity=manual[i]
            if amount!=D(row['gross_amount']):
                row['gross_amount']=format(amount,'.2f')
            if row['event']=='DIVIDEND_PAYMENT' and amount!=D(row['cash_delta']):
                if verify:
                    reject(row['date'],'股息到账与现金流水不一致')
                row['cash_delta']=format(amount,'.2f')
            event_key=f"{row['code']}:{source['record_date']}:{source['ex_date']}"
            manual_events[event_key]=dict(asset_id=stage.code_to_asset_id[row['code']],
                record_date=source['record_date'],ex_date=source['ex_date'],payment_date=source['payment_date'],
                amount=float(amount),quantity=float(quantity),paid=source['payment_date']<=end)
        by_day[row['date']].append(row)
    nav_map = {r['date']:r for r in nav}
    output, carry_flow, explicit_receivable = [], D(0), defaultdict(D)
    for day in sorted(set(nav_map) | set(by_day) | set(split_days)):
        if day > end:
            reject(day, '超出已估值区间')
        day_date = date.fromisoformat(day)
        for event in split_days[day]:
            convert_position(state,event)
        # Already recognized dividends due today can fund today's trades;
        # settlement itself is applied exactly once by apply_dividends below.
        available_payment=sum((D(str(x['amount'])) for x in state.dividend_receivables
                               if x['payment_date']<=day_date), D(0))
        # Apply intraday ledger order; record-date holdings use closing quantities.
        for row in by_day[day]:
            event, code = row['event'], row['code']
            if event in ('BUY','SELL','INTERNAL_TRANSFER_IN'):
                if day not in nav_map or code not in stage.code_to_asset_id:
                    reject(day, f'{code} 缺少交易日行情或不属于组合')
                asset = stage.code_to_asset_id[code]
                pos = state.position(asset)
                q, held = D(row['quantity']), D(str(pos.quantity))
                after = held + (-q if event=='SELL' else q)
                if q <= 0 or after < 0:
                    reject(day, f'{code} 成交后持仓不足')
                if event!='SELL':
                    pos.cost_basis = float((held*D(str(pos.cost_basis))+D(row['gross_amount'])+D(row['fee']))/after)
                pos.quantity = float(after)
                if not after:
                    del state.positions[asset]
            elif event in ('DIVIDEND_PAYMENT','DIVIDEND_RECEIVABLE'):
                explicit_receivable[code]+=D(row['gross_amount'])*(1 if event=='DIVIDEND_RECEIVABLE' else -1)
                if explicit_receivable[code]<0:
                    reject(day,f'{code} 股息付款超过应收')
            elif event not in ('INITIAL_CAPITAL','DEPOSIT','WITHDRAWAL'):
                reject(day,f'不支持的账户事件 {event}')
            state.cash = float(D(str(state.cash))+D(row['cash_delta']))
            if D(str(state.cash)) + available_payment < 0:
                reject(day,'流水导致现金不足')
            carry_flow += D(row['external_flow'])
        if day not in nav_map:
            continue
        state.last_date=day_date
        state.live_accounting.setdefault('holdings',{})[day]={a:p.quantity for a,p in state.positions.items()}
        if verify and day in original.live_accounting.get('holdings',{}):
            expected={k:float(v) for k,v in original.live_accounting['holdings'][day].items() if float(v)}
            if state.live_accounting['holdings'][day]!=expected:
                reject(day,'原始流水无法复原已确认的收盘持仓快照')
        apply_dividends(state,day_date,div_path,stage.code_to_asset_id,stage.portfolio_dir/'execution_ledger.csv')
        saved=nav_map[day]
        booked=decode_valuation_prices(saved.get('valuation_prices'),stage.code_to_asset_id)
        if booked is not None:
            prices={stage.code_to_asset_id[code]:price for code,price in booked.items()}
        else:
            bars = market.bars_on(day_date)
            require_ex_prices(state.positions,bars,day)
            if set(bars)!=set(stage.assets) or any(day_date not in frame.index for frame in market.frames.values()):
                reject(day,'缺少完整收盘行情')
            prices={a:b.close for a,b in bars.items()}
        total = state.total_value(prices)
        total+=float(sum(explicit_receivable.values()))
        # Existing reconcile baselines may label the first row's subscription zero.
        if day!=start and carry_flow!=D(saved['external_flow']):
            reject(day,'外部资金流与流水不一致')
        carry_flow=D(0)
        row=dict(saved,cash=f'{state.cash:.2f}',positions_value=f'{total-state.cash:.2f}',total_value=f'{total:.2f}')
        if verify and any(D(row[f])!=D(saved[f]) for f in ('cash','positions_value','total_value')):
            reject(day,'原始流水无法复原当日现金或持仓市值')
        output.append(row)
    # Mark manual entitlements as recognized for the next scheduled run; the
    # reporting reader already deduplicates state and ledger by code/date.
    for event_key,event in manual_events.items():
        state.live_accounting['dividends'][event_key]=event
        if not event['paid'] and event['amount']:
            code=event_key.split(':')[0]
            explicit_receivable[code]-=D(str(event['amount']))
            state.dividend_receivables.append(dict(asset_id=event['asset_id'],amount=event['amount'],
                payment_date=date.fromisoformat(event['payment_date'])))
    for code, balance in explicit_receivable.items():
        if balance:
            reject(end,f'{code} 股息应收尚无可核对的付款日或结转检查点')
    stage._recompute_unit_chain(output)
    if verify:
        stored=original.live_accounting.get('dividends',{})
        rebuilt=state.live_accounting['dividends']
        for key in sorted(stored.keys() | rebuilt.keys()):
            if stored.get(key)!=rebuilt.get(key):
                event=stored.get(key) or rebuilt[key]
                reject(event['ex_date'],f"{key} 分红权益、金额或到账状态与原账不符，请核对分红来源")
        def receivables(st):
            return Counter((r['asset_id'],r['payment_date'],r['amount']) for r in st.dividend_receivables)
        before,after=receivables(original),receivables(state)
        if before!=after:
            asset,payment,_=next(iter((before-after) or (after-before)))
            reject(payment,f'{asset} 应收股息与原账不符，请核对付款日和金额')
        positions=lambda st:{a:(p.quantity,round(p.cost_basis,6)) for a,p in st.positions.items() if p.quantity}
        if positions(state)!=positions(original) or abs(state.cash-original.cash)>.005:
            reject(end,'原始流水无法复原当前现金、持仓或成本')
        for row,saved in zip(output,nav):
            if abs(D(row['unit_nav'])-D(saved['unit_nav']))>D('.00000002') or abs(D(row['units'])-D(saved['units']))>D('.000002'):
                reject(row['date'],'原单位净值或份额链无法复原')
    return state, output


def stage_edit(portfolio, trade, base, amounts):
    columns, rows=ledger(base['execution_ledger.csv'])
    match=next(((i,r) for i,r in enumerate(rows) if key(i,r)==trade.edit_id and r['event'] in ('BUY','SELL','INTERNAL_TRANSFER_IN')),None)
    if not match:
        reject(trade.day,'原成交已变化或不存在，请刷新重选')
    idx, old=match
    start=min(old['date'],trade.day)
    if old['event']=='INTERNAL_TRANSFER_IN':
        if D(old['external_flow']) or D(old['cash_delta'])!=-D(old['gross_amount'])-D(old['fee']):
            reject(old['date'],'原划入并非以策略现金等额扣款的内部划入，不能推断外部资金流')
    gross, delta=amounts
    changed=dict(old,date=trade.day,event=trade.event,code=trade.code,quantity=trade.quantity,
                 price=trade.price,fee=trade.fee,gross_amount=str(gross),cash_delta=str(delta),external_flow='0')
    def csv_bytes(fields, values):
        out=io.StringIO(newline='')
        w=csv.DictWriter(out,fieldnames=fields); w.writeheader(); w.writerows(values)
        return out.getvalue().encode('utf-8-sig')
    with TemporaryDirectory() as tmp:
        stage=LivePortfolio('replay',portfolio.config,output_root=Path(tmp))
        stage.portfolio_dir.mkdir()
        for name, content in base.items():
            (stage.portfolio_dir/name).write_bytes(content)
        nav=stage._read_real_nav_rows()
        original=stage._load_state()
        if not nav or not original:
            reject(start,'缺少账户检查点或估值')
        if len(set(r['date'] for r in nav))!=len(nav) or nav!=sorted(nav,key=lambda r:r['date']):
            reject(start,'净值日期重复或倒序')
        end=nav[-1]['date']
        if trade.day not in {r['date'] for r in nav}:
            reject(trade.day,'缺少成交日估值及行情')
        latest=max(stage._latest_account_date(original,nav),original.live_accounting.get('cash_asof',''),
                   max(original.live_accounting.get('holdings',{}),default=''))
        if latest>end:
            reject(latest,'最新账户事件尚无估值')
        try:
            feed_path=snapshot_dividend_feed(stage,start)
            replay(stage,nav,rows,original,feed_path,verify=True)
            load_daily_history(stage.config,stage.portfolio_dir,end)
            rows[idx]=changed
            (stage.portfolio_dir/'execution_ledger.csv').write_bytes(csv_bytes(columns,rows))
            state, output=replay(stage,nav,rows,original,feed_path,verify=False)
            (stage.portfolio_dir/'execution_ledger.csv').write_bytes(csv_bytes(columns,rows))
            original.positions,original.cash=state.positions,state.cash
            original.dividend_receivables=state.dividend_receivables
            for field in ('holdings','dividends','processed_through'):
                original.live_accounting[field]=state.live_accounting[field]
            original.live_accounting.setdefault('trade_revisions',[]).append(dict(before=old,after=changed,base=revision(base)))
            from .live_manual_trade import _has_ticket_artifact
            if _has_ticket_artifact(portfolio,end) or original.strategy_state.get('_live_strategy_runtime',{}).get('plan_date')==end:
                original.live_accounting['manual_frozen_plan']=end
            from .live import write_json
            write_json(stage.state_path,original.to_dict())
            stage.real_nav_path.write_bytes(csv_bytes(list(nav[0]),output))
            load_daily_history(stage.config,stage.portfolio_dir,end)
        except AccountConflict:
            raise
        except (ValueError,ArithmeticError,KeyError,FileNotFoundError,RuntimeError) as exc:
            reject(start,str(exc))
        asset=portfolio.code_to_asset_id[trade.code]
        qty=state.positions[asset].quantity if asset in state.positions else 0
        return image(stage.portfolio_dir),dict(revision=revision(base),gross=str(gross),fee=trade.fee,cash_delta=str(delta),
            cash=f'{state.cash:.2f}',quantity=str(qty),replay_from=start,replay_through=end,
            before=old,unit_nav=output[-1]['unit_nav'])
